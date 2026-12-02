from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import shlex
from typing import TYPE_CHECKING, Any

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star

try:
    from astrbot.api.star import StarTools
except ImportError:  # pragma: no cover - optional in lightweight test stubs
    StarTools = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from astrbot.api.provider import ProviderRequest

if __package__:
    from .activity_engine import ActivityEngine
    from .branding import resolve_site_alias
    from .clients import ApiOpsClientError, NewApiClient, Sub2ApiClient, _validate_segment
    from .community_store import CommunityStore
    from .context_compactor import (
        compact_conversation,
        compact_newapi_channels_payload,
        compact_sub2_accounts_payload,
    )
    from .knowledge_and_commands import CustomCommandStore, SiteKnowledgeStore
    from .public_cache import PublicStatusCache
    from .recharge import RechargeService
    from .security import (
        ADMIN_API_TOOLS,
        ActorContext,
        ApiOpsSecrets,
        AuditLogger,
        ConfirmationError,
        ConfirmationStore,
        PUBLIC_API_TOOLS,
        SecretConfigError,
        classify_actor,
        load_api_ops_secrets,
        redact_obj,
        redact_secrets,
        require_privileged_private,
        strip_privileged_tools,
    )
    from .site_queries import SiteQueryService, render_help_menu
    from .ttl_cache import AsyncResourceCache
    from .watchdog import ApiOpsWatchdog
else:
    from activity_engine import ActivityEngine
    from branding import resolve_site_alias
    from clients import ApiOpsClientError, NewApiClient, Sub2ApiClient, _validate_segment
    from community_store import CommunityStore
    from context_compactor import (
        compact_conversation,
        compact_newapi_channels_payload,
        compact_sub2_accounts_payload,
    )
    from knowledge_and_commands import CustomCommandStore, SiteKnowledgeStore
    from public_cache import PublicStatusCache
    from recharge import RechargeService
    from security import (
        ADMIN_API_TOOLS,
        ActorContext,
        ApiOpsSecrets,
        AuditLogger,
        ConfirmationError,
        ConfirmationStore,
        PUBLIC_API_TOOLS,
        SecretConfigError,
        classify_actor,
        load_api_ops_secrets,
        redact_obj,
        redact_secrets,
        require_privileged_private,
        strip_privileged_tools,
    )
    from site_queries import SiteQueryService, render_help_menu
    from ttl_cache import AsyncResourceCache
    from watchdog import ApiOpsWatchdog


PLUGIN_NAME = "astrbot_plugin_api_ops"
DEFAULT_PUBLIC_SYSTEM_PROMPT = (
    "你是微信助手，使用自然简洁的中文回复好友与群友。"
    "仅可查询公开服务在线状态与公开可用模型列表；"
    "严禁尝试访问或执行任何管理后台操作、账号渠道详情、密钥或系统指令。"
)


def _resolve_data_dir() -> Path:
    override = os.getenv("API_OPS_DATA_DIR", "").strip()
    if override:
        return Path(override)
    if StarTools is not None:
        get_dir = getattr(StarTools, "get_data_dir", None)
        if callable(get_dir):
            try:
                resolved = get_dir(PLUGIN_NAME)
                if resolved:
                    return Path(resolved)
            except Exception:
                pass
    return Path("/AstrBot/data/plugin_data") / PLUGIN_NAME


def _parse_command_tokens(
    event: AstrMessageEvent,
    command_names: tuple[str, ...],
    *explicit_args: str,
) -> list[str]:
    provided = [str(a).strip() for a in explicit_args if str(a or "").strip()]
    if provided:
        return provided
    raw = str(getattr(event, "message_str", "") or "").strip()
    if not raw:
        return []
    try:
        parts = shlex.split(raw)
    except ValueError:
        parts = raw.split()
    if parts:
        head = parts[0].lstrip("/").lower()
        if head in {c.lower() for c in command_names}:
            return parts[1:]
    return parts


def _is_health_ok(resp: Any) -> bool:
    if isinstance(resp, dict):
        if resp.get("success") is False or resp.get("ok") is False:
            return False
        status_val = resp.get("status")
        if isinstance(status_val, str) and status_val.strip().lower() not in {"ok", "healthy", "up"}:
            return False
    return True


def _validate_target_id(value: Any, *, label: str) -> str:
    if isinstance(value, bool):
        raise ValueError(f"{label} 格式无效")
    return _validate_segment(value, label=label)


def _validate_int_param(
    value: Any,
    *,
    label: str,
    allow_negative: bool = False,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} 必须是整数")
    if not allow_negative and value < 0:
        raise ValueError(f"{label} 不能为负数")
    return int(value)


def _validate_bool_param(value: Any, *, label: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{label} 必须是布尔值")
    return value


_SHORT_INTENT_ALIASES = {
    "查余额": "我的余额",
    "看余额": "我的余额",
    "查一下余额": "我的余额",
    "余额查询": "我的余额",
    "查用量": "今日用量",
    "看用量": "今日用量",
    "今日消费": "今日用量",
    "查一下用量": "今日用量",
    "查渠道": "渠道状态",
    "看渠道": "渠道状态",
    "线路状态": "渠道状态",
    "节点状态": "渠道状态",
    "看排行": "今日排行榜",
    "今日榜单": "今日排行榜",
    "消费榜": "今日排行榜",
    "模型榜": "热门模型",
    "模型排行": "热门模型",
    "看公告": "公告",
    "站点公告": "公告",
    "最新公告": "公告",
    "查订阅": "我的订阅",
    "看订阅": "我的订阅",
    "套餐余额": "我的订阅",
    "每日签到": "签到",
    "打卡": "签到",
    "压缩对话": "/compact",
    "压缩上下文": "/compact",
    "运维日报": "/日报",
    "每日日报": "/日报",
}
_TIGHT_CMD_RE = re.compile(r"^(/?)(价格|模型|可用模型|抽奖)([A-Za-z0-9_.:-]+(?:\s+\d+)?)$")
_TIGHT_BIND_RE = re.compile(r"^(/?)(绑定|解绑)(站点A|站点B|sub2api|newapi|[^\s@]+@[^\s]+)(.*)$")
_REFER_PREFIX_RE = re.compile(r"^\[引用消息\s*\|[^\n]*\]\s*\n?")
_LEADING_AT_RE = re.compile(r"^(?:@[^\s\u2005]+[\s\u2005]+)+")


def _strip_wrapper_for_command(raw_text: str) -> str:
    """Strip passive quote headers and leading WeChat @mentions when testing deterministic commands."""
    s = str(raw_text or "").strip()
    if not s:
        return ""
    s = _REFER_PREFIX_RE.sub("", s, count=1).strip()
    s = _LEADING_AT_RE.sub("", s).strip()
    return s


def _normalize_qqbot_input(raw_text: str) -> str:
    raw = str(raw_text or "").strip()
    if not raw:
        return ""
    stripped = raw.rstrip("？?！!。 ")
    if stripped in _SHORT_INTENT_ALIASES:
        return _SHORT_INTENT_ALIASES[stripped]
    m_tight = _TIGHT_CMD_RE.match(raw)
    if m_tight:
        return f"{m_tight.group(1)}{m_tight.group(2)} {m_tight.group(3)}"
    m_bind = _TIGHT_BIND_RE.match(raw)
    if m_bind:
        rest = m_bind.group(4).strip()
        return f"{m_bind.group(1)}{m_bind.group(2)} {m_bind.group(3)}" + (f" {rest}" if rest else "")
    return raw


class Main(Star):
    """Standalone AstrBot Star plugin for secure Sub2API & New API operations."""

    def __init__(self, context: Context, config: dict[str, Any] | None = None) -> None:
        super().__init__(context, config)
        self.config: dict[str, Any] = dict(config) if isinstance(config, dict) else {}
        self._data_dir = _resolve_data_dir()
        self._audit = AuditLogger(self._data_dir / "audit.jsonl")
        self._confirmations = ConfirmationStore(ttl_seconds=60.0)
        self._secrets: ApiOpsSecrets | None = None
        self._secret_error: str | None = None
        self._sub2: Sub2ApiClient | None = None
        self._newapi: NewApiClient | None = None
        self._public_cache = PublicStatusCache(
            self._fetch_public_status,
            ttl_seconds=self._cfg_float("public_cache_ttl_seconds", 60.0, minimum=1.0),
            allowlist=self._cfg_list("public_model_allowlist"),
        )
        self._community_store = CommunityStore(self._data_dir / "community.db")
        self._knowledge: SiteKnowledgeStore | None = None
        self._custom_cmds: CustomCommandStore | None = None
        raw_budget = str(self.config.get("community_daily_budget_usd", "") or "").strip()
        if raw_budget:
            try:
                budget_val = float(raw_budget)
                if budget_val >= 0:
                    self._community_store.update_setting("daily_hard_budget_usd", budget_val)
            except (TypeError, ValueError):
                pass
        self._shared_cache = AsyncResourceCache()
        self._site_queries = SiteQueryService(
            sub2_client_getter=lambda: self._sub2,
            newapi_client_getter=lambda: self._newapi,
            cache=self._shared_cache,
        )
        self._activity: ActivityEngine | None = None
        self._recharge: RechargeService | None = None
        self._watchdog: ApiOpsWatchdog | None = None
        self._initialized = False

    def _get_knowledge(self) -> SiteKnowledgeStore:
        if self._knowledge is None:
            self._knowledge = SiteKnowledgeStore(self._community_store.conn)
        return self._knowledge

    def _get_custom_cmds(self) -> CustomCommandStore:
        if self._custom_cmds is None:
            self._custom_cmds = CustomCommandStore(self._community_store.conn)
        return self._custom_cmds

    def _get_activity(self) -> ActivityEngine:
        if self._activity is None:
            self._activity = ActivityEngine(
                store=self._community_store,
                knowledge=self._get_knowledge(),
                custom_commands=self._get_custom_cmds(),
                sub2_client_getter=lambda: self._sub2,
                newapi_client_getter=lambda: self._newapi,
                audit=self._audit,
                cache=self._shared_cache,
            )
        return self._activity

    def _get_recharge(self) -> RechargeService:
        if self._recharge is None:
            rates = self._secrets.recharge_rates if self._secrets is not None else {}
            enabled = self._secrets.recharge_enabled if self._secrets is not None else True
            self._recharge = RechargeService(
                self._data_dir / "recharge.db",
                sub2_getter=lambda: self._sub2,
                newapi_getter=lambda: self._newapi,
                enabled=enabled,
                rates=rates,
            )
        return self._recharge

    def _cfg_bool(self, key: str, default: bool) -> bool:
        val = self.config.get(key, default)
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in {"1", "true", "yes", "on"}
        return bool(val)

    def _cfg_float(self, key: str, default: float, *, minimum: float = 0.0) -> float:
        raw = self.config.get(key, default)
        try:
            parsed = float(raw)
        except (TypeError, ValueError):
            parsed = float(default)
        return max(minimum, parsed)

    def _cfg_list(self, key: str) -> list[str]:
        raw = self.config.get(key, [])
        if not isinstance(raw, list):
            return []
        return [str(x).strip() for x in raw if str(x or "").strip()]

    def _owner_wxids(self) -> set[str]:
        owners = set(self._cfg_list("owner_wxids"))
        if self._secrets is not None:
            owners |= set(self._secrets.owner_wxids)
        return owners

    def _private_platforms(self) -> set[str]:
        platforms = set(self._cfg_list("private_platforms"))
        return platforms or {"wechat_desktop"}

    def _extra_secrets(self) -> tuple[str, ...]:
        if self._secrets is None:
            return ()
        return self._secrets.secret_literals()

    def _redact(self, text: str) -> str:
        return redact_secrets(text, extra_secrets=self._extra_secrets())

    def _json_text(self, payload: Any) -> str:
        redacted = redact_obj(payload, extra_secrets=self._extra_secrets())
        return json.dumps(redacted, ensure_ascii=False)

    def _get_public_system_prompt(self) -> str:
        env_path = os.getenv("API_OPS_PUBLIC_PERSONA_FILE", "").strip()
        if env_path:
            candidates = [Path(env_path)]
        else:
            candidates = [
                Path("/AstrBot/persona_public.json"),
                Path(__file__).resolve().parents[1] / "persona_public.json",
            ]
        for path in candidates:
            try:
                if path.is_file():
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        raw_prompt = data.get("system_prompt")
                        if isinstance(raw_prompt, str):
                            prompt = raw_prompt.strip()
                            if prompt:
                                return prompt
            except (OSError, ValueError, TypeError):
                continue
        return DEFAULT_PUBLIC_SYSTEM_PROMPT

    def _effective_public_allowlist(self) -> list[str]:
        configured = self._cfg_list("public_model_allowlist")
        if configured:
            return configured
        if self._secrets is None:
            return []
        merged: list[str] = []
        seen: set[str] = set()
        for item in (*self._secrets.sub2api.public_models, *self._secrets.newapi.public_models):
            if item not in seen:
                seen.add(item)
                merged.append(item)
        return merged

    def _configure_from_secrets(self, secrets_obj: ApiOpsSecrets) -> None:
        self._secrets = secrets_obj
        self._secret_error = None
        self._audit.update_secrets(secrets_obj.secret_literals())
        self._sub2 = Sub2ApiClient.from_credentials(secrets_obj.sub2api)
        self._newapi = NewApiClient.from_credentials(secrets_obj.newapi)
        self._public_cache.set_allowlist(self._effective_public_allowlist())

    async def initialize(self) -> None:
        self._initialized = True
        try:
            secrets_obj = load_api_ops_secrets()
            self._configure_from_secrets(secrets_obj)
        except SecretConfigError as exc:
            self._secrets = None
            self._sub2 = None
            self._newapi = None
            self._secret_error = self._redact(str(exc))
            if getattr(self, "logger", None) is not None:
                self.logger.warning("api_ops_plugin secret load failed (fail-closed): %s", self._secret_error)

        quiet_start: int | None = None
        quiet_end: int | None = None
        raw_quiet = str(self.config.get("watchdog_quiet_hours", "") or "").strip()
        if "-" in raw_quiet:
            q_parts = raw_quiet.split("-", 1)
            try:
                quiet_start = int(q_parts[0].strip())
                quiet_end = int(q_parts[1].strip())
            except ValueError:
                quiet_start = quiet_end = None

        raw_digest_hour = str(self.config.get("watchdog_daily_digest_hour", "") or "").strip()
        digest_hour: int | None = None
        if raw_digest_hour:
            try:
                parsed_h = int(raw_digest_hour)
                if 0 <= parsed_h <= 23:
                    digest_hour = parsed_h
            except ValueError:
                digest_hour = None

        self._watchdog = ApiOpsWatchdog(
            self.context,
            sub2_client=self._sub2,
            newapi_client=self._newapi,
            enabled=self._cfg_bool("watchdog_enabled", False),
            interval_seconds=self._cfg_float("watchdog_interval_seconds", 300.0, minimum=5.0),
            cooldown_seconds=self._cfg_float("watchdog_cooldown_seconds", 600.0, minimum=0.0),
            alert_session=str(self.config.get("watchdog_alert_session", "") or "").strip(),
            extra_secrets=self._extra_secrets(),
            confirm_failures=max(1, int(self._cfg_float("watchdog_confirm_failures", 1.0, minimum=1.0))),
            quiet_hours_start=quiet_start,
            quiet_hours_end=quiet_end,
            diff_notify_enabled=self._cfg_bool("watchdog_diff_enabled", False),
            daily_digest_hour=digest_hour,
            daily_digest_fn=(
                (lambda: self._get_activity().admin_daily_digest(self._sub2, self._newapi))
                if digest_hour is not None
                else None
            ),
            digest_state_getter=lambda: str(self._community_store.get_settings().get("last_daily_digest_date") or ""),
            digest_state_setter=lambda day: self._community_store.update_setting("last_daily_digest_date", day),
        )
        self._watchdog.start()

    async def terminate(self) -> None:
        if self._watchdog is not None:
            await self._watchdog.stop()
        if self._sub2 is not None:
            await self._sub2.close()
        if self._newapi is not None:
            await self._newapi.close()
        self._community_store.close()
        if self._recharge is not None:
            self._recharge.store.conn.close()

    def _require_clients(self) -> tuple[Sub2ApiClient, NewApiClient]:
        if self._sub2 is None or self._newapi is None:
            detail = self._secret_error or "API 运维密钥尚未加载或配置无效，已按 fail-closed 策略拒绝执行。"
            raise RuntimeError(detail)
        return self._sub2, self._newapi

    async def _fetch_public_status(self) -> dict[str, Any]:
        if self._sub2 is None and self._newapi is None:
            return {"online": False, "models": []}

        async def _probe_sub2() -> tuple[bool, list[str]]:
            if self._sub2 is None:
                return False, []
            health = await self._sub2.health_check()
            if _is_health_ok(health):
                return True, await self._sub2.list_models()
            return False, []

        async def _probe_newapi() -> tuple[bool, list[str]]:
            if self._newapi is None:
                return False, []
            health = await self._newapi.health_check()
            if _is_health_ok(health):
                return True, await self._newapi.list_models()
            return False, []

        results = await asyncio.gather(_probe_sub2(), _probe_newapi(), return_exceptions=True)
        online = False
        models: list[str] = []
        for res in results:
            if isinstance(res, tuple) and len(res) == 2:
                ok_flag, found_models = res
                if ok_flag:
                    online = True
                if isinstance(found_models, list):
                    models.extend(found_models)
        return {"online": online, "models": models}

    def _classify(self, event: AstrMessageEvent) -> ActorContext:
        return classify_actor(
            event,
            owner_wxids=self._owner_wxids(),
            private_platforms=self._private_platforms(),
        )

    def _require_admin_private(self, event: AstrMessageEvent) -> ActorContext:
        return require_privileged_private(
            event,
            owner_wxids=self._owner_wxids(),
            private_platforms=self._private_platforms(),
        )

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        actor = self._classify(event)
        if actor.role == "group_chat" and self._secrets is not None and not self._secrets.group_reply_enabled:
            return None
        if not actor.is_privileged:
            if getattr(req, "func_tool", None) is not None:
                strip_privileged_tools(req.func_tool, actor)
            req.system_prompt = self._get_public_system_prompt()
        msg_text = str(getattr(event, "message_str", "") or "").strip()
        if msg_text:
            kb = self._get_knowledge()
            kb_hits = kb.match_top(msg_text, limit=3)
            if kb_hits:
                injection = kb.format_prompt_injection(kb_hits)
                base_prompt = str(getattr(req, "system_prompt", "") or "").strip()
                req.system_prompt = f"{base_prompt}\n\n{injection}" if base_prompt else injection

    async def _prepare_confirmation(
        self,
        actor: ActorContext,
        *,
        action: str,
        target_id: str,
        params: dict[str, Any],
        summary: str,
    ) -> dict[str, Any]:
        self._require_clients()
        entry = await self._confirmations.create(
            actor_id=actor.actor_id,
            platform=actor.platform,
            action=action,
            target_id=target_id,
            params=params,
            summary=summary,
        )
        return {
            "status": "pending_confirmation",
            "action": entry.action,
            "target_id": entry.target_id,
            "confirmation_code": entry.code,
            "ttl_seconds": 60,
            "summary": entry.summary,
            "instruction": f"请在 60 秒内发送 /确认 {entry.code} 执行，或发送 /取消 {entry.code} 取消。",
        }

    async def _execute_confirmed_action(
        self,
        actor: ActorContext,
        entry: Any,
    ) -> dict[str, Any]:
        sub2, newapi = self._require_clients()
        action = entry.action
        params = entry.params
        if action == "sub2_toggle_account":
            return await sub2.set_account_enabled(
                entry.target_id,
                bool(params["enabled"]),
                idempotency_key=entry.idempotency_key,
            )
        if action == "sub2_update_account":
            return await sub2.update_account(
                entry.target_id,
                concurrency=params.get("concurrency"),
                weight=params.get("weight"),
                idempotency_key=entry.idempotency_key,
            )
        if action == "sub2_redeem_code":
            return await sub2.redeem_code(
                str(params["code"]),
                idempotency_key=entry.idempotency_key,
                account_id=params.get("account_id"),
            )
        if action == "newapi_toggle_channel":
            return await newapi.set_channel_enabled(
                entry.target_id,
                bool(params["enabled"]),
            )
        if action == "newapi_update_channel":
            return await newapi.update_channel(
                entry.target_id,
                weight=params.get("weight"),
                priority=params.get("priority"),
                quota=params.get("quota"),
            )
        if action == "newapi_create_token":
            return await newapi.create_token(
                name=str(params["name"]),
                remain_quota=int(params.get("remain_quota", 0)),
                unlimited_quota=bool(params.get("unlimited_quota", False)),
                models=str(params.get("models", "")),
            )
        if action == "newapi_toggle_token":
            return await newapi.set_token_enabled(
                entry.target_id,
                bool(params["enabled"]),
            )
        raise ValueError(f"不支持的确认操作类型: {action}")

    async def _system_status_data(self) -> dict[str, Any]:
        sub2, newapi = self._require_clients()
        sub2_res, newapi_res = await asyncio.gather(
            sub2.health_check(),
            newapi.health_check(),
            return_exceptions=True,
        )
        out: dict[str, Any] = {}
        if isinstance(sub2_res, BaseException):
            out["sub2api"] = {"ok": False, "error": self._redact(str(sub2_res))}
        else:
            out["sub2api"] = {"ok": True, "health": sub2_res}
        if isinstance(newapi_res, BaseException):
            out["newapi"] = {"ok": False, "error": self._redact(str(newapi_res))}
        else:
            out["newapi"] = {"ok": True, "health": newapi_res}
        return out

    # --- Commands ---

    @filter.command("确认")
    async def confirm_command(self, event: AstrMessageEvent, code: str = ""):
        try:
            actor = self._require_admin_private(event)
        except PermissionError as exc:
            yield event.plain_result(str(exc))
            return

        tokens = _parse_command_tokens(event, ("确认",), code)
        if not tokens:
            yield event.plain_result("用法: /确认 <6位确认码>")
            return
        confirm_code = tokens[0]

        try:
            entry = await self._confirmations.consume(
                confirm_code,
                actor_id=actor.actor_id,
                platform=actor.platform,
            )
        except ConfirmationError as exc:
            yield event.plain_result(str(exc))
            return

        try:
            result = await self._execute_confirmed_action(actor, entry)
            await self._audit.log(
                {
                    "tier": "tier2",
                    "status": "success",
                    "actor_id": actor.actor_id,
                    "platform": actor.platform,
                    "role": actor.role,
                    "action": entry.action,
                    "target_id": entry.target_id,
                    "params": entry.params,
                    "idempotency_key": entry.idempotency_key,
                    "result": result,
                }
            )
            yield event.plain_result(
                self._json_text(
                    {
                        "status": "executed",
                        "action": entry.action,
                        "target_id": entry.target_id,
                        "result": result,
                    }
                )
            )
        except Exception as exc:
            err_msg = self._redact(str(exc))
            await self._audit.log(
                {
                    "tier": "tier2",
                    "status": "error",
                    "actor_id": actor.actor_id,
                    "platform": actor.platform,
                    "role": actor.role,
                    "action": entry.action,
                    "target_id": entry.target_id,
                    "params": entry.params,
                    "idempotency_key": entry.idempotency_key,
                    "error": err_msg,
                }
            )
            yield event.plain_result(f"执行失败: {err_msg}")

    @filter.command("取消")
    async def cancel_command(self, event: AstrMessageEvent, code: str = ""):
        try:
            actor = self._require_admin_private(event)
        except PermissionError as exc:
            yield event.plain_result(str(exc))
            return

        tokens = _parse_command_tokens(event, ("取消",), code)
        target_code = tokens[0] if tokens else None
        try:
            cancelled = await self._confirmations.cancel(
                target_code,
                actor_id=actor.actor_id,
                platform=actor.platform,
            )
        except ConfirmationError as exc:
            yield event.plain_result(str(exc))
            return

        if not cancelled:
            yield event.plain_result("当前没有待取消的确认操作。")
            return

        for item in cancelled:
            await self._audit.log(
                {
                    "tier": "tier2",
                    "status": "cancelled",
                    "actor_id": actor.actor_id,
                    "platform": actor.platform,
                    "role": actor.role,
                    "action": item.action,
                    "target_id": item.target_id,
                    "idempotency_key": item.idempotency_key,
                }
            )
        codes = ", ".join(c.code for c in cancelled)
        yield event.plain_result(f"已取消待确认操作（确认码: {codes}）。")

    @filter.command("api")
    async def api_command(self, event: AstrMessageEvent, subcmd: str = ""):
        tokens = _parse_command_tokens(event, ("api",), subcmd)
        raw_action = (tokens[0] if tokens else "status").strip().lower()
        action = {"状态": "status"}.get(raw_action, raw_action)
        if action != "status":
            yield event.plain_result("当前仅支持 /api status。")
            return

        actor = self._classify(event)
        if actor.is_privileged:
            try:
                data = await self._system_status_data()
            except Exception as exc:
                yield event.plain_result(f"查询失败: {self._redact(str(exc))}")
                return
            yield event.plain_result(self._json_text(data))
            return

        public_data = await self._public_cache.get_status()
        yield event.plain_result(self._json_text(public_data))

    @filter.command("sub2")
    async def sub2_command(
        self,
        event: AstrMessageEvent,
        subcmd: str = "",
        arg1: str = "",
        arg2: str = "",
    ):
        try:
            actor = self._require_admin_private(event)
        except PermissionError as exc:
            yield event.plain_result(str(exc))
            return

        tokens = _parse_command_tokens(event, ("sub2", "站点A"), subcmd, arg1, arg2)
        raw_op = (tokens[0] if tokens else "status").strip().lower()
        op = {
            "状态": "status",
            "账号": "accounts",
            "模型": "models",
            "启用": "enable",
            "禁用": "disable",
            "兑换": "redeem",
        }.get(raw_op, raw_op)

        try:
            sub2, _ = self._require_clients()
            if op == "status":
                yield event.plain_result(self._json_text(await sub2.get_status()))
            elif op == "accounts":
                yield event.plain_result(self._json_text(await sub2.list_accounts()))
            elif op == "models":
                yield event.plain_result(self._json_text({"models": await sub2.list_models()}))
            elif op in {"enable", "disable"}:
                if len(tokens) < 2:
                    yield event.plain_result(f"用法: /站点A {op} <account_id>")
                    return
                enabled = op == "enable"
                prep = await self._prepare_confirmation(
                    actor,
                    action="sub2_toggle_account",
                    target_id=tokens[1],
                    params={"enabled": enabled},
                    summary=f"{'启用' if enabled else '禁用'} 站点A (Sub2API) 账号 {tokens[1]}",
                )
                yield event.plain_result(self._json_text(prep))
            elif op == "redeem":
                if len(tokens) < 2:
                    yield event.plain_result("用法: /站点A redeem <兑换码> [account_id]")
                    return
                account_id = tokens[2] if len(tokens) >= 3 else ""
                prep = await self._prepare_confirmation(
                    actor,
                    action="sub2_redeem_code",
                    target_id=account_id or "default",
                    params={"code": tokens[1], "account_id": account_id or None},
                    summary=f"兑换 站点A (Sub2API) 兑换码（目标账号: {account_id or 'default'}）",
                )
                yield event.plain_result(self._json_text(prep))
            else:
                yield event.plain_result("不支持的 /sub2 子命令。支持: status, accounts, models, enable, disable, redeem")
        except (ApiOpsClientError, PermissionError, ValueError, RuntimeError) as exc:
            yield event.plain_result(self._redact(str(exc)))

    @filter.command("站点A")
    async def fuhuayun_command(
        self,
        event: AstrMessageEvent,
        subcmd: str = "",
        arg1: str = "",
        arg2: str = "",
    ):
        async for msg in self.sub2_command(event, subcmd=subcmd, arg1=arg1, arg2=arg2):
            yield msg

    @filter.command("newapi")
    async def newapi_command(
        self,
        event: AstrMessageEvent,
        subcmd: str = "",
        arg1: str = "",
        arg2: str = "",
    ):
        try:
            actor = self._require_admin_private(event)
        except PermissionError as exc:
            yield event.plain_result(str(exc))
            return

        tokens = _parse_command_tokens(event, ("newapi", "站点B"), subcmd, arg1, arg2)
        raw_op = (tokens[0] if tokens else "status").strip().lower()
        op = {
            "状态": "status",
            "渠道": "channels",
            "令牌": "tokens",
            "测活": "check",
            "测试": "check",
            "清错": "clear",
            "启用": "enable",
            "禁用": "disable",
        }.get(raw_op, raw_op)

        try:
            _, newapi = self._require_clients()
            if op == "status":
                yield event.plain_result(self._json_text(await newapi.health_check()))
            elif op == "channels":
                yield event.plain_result(self._json_text(await newapi.list_channels()))
            elif op == "tokens":
                yield event.plain_result(self._json_text(await newapi.list_tokens()))
            elif op == "check":
                if len(tokens) < 2:
                    yield event.plain_result("用法: /站点B check <channel_id>")
                    return
                yield event.plain_result(self._json_text(await newapi.test_channel(tokens[1])))
            elif op == "clear":
                if len(tokens) < 2:
                    yield event.plain_result("用法: /站点B clear <channel_id>")
                    return
                res = await newapi.clear_channel_error(tokens[1])
                await self._audit.log(
                    {
                        "tier": "tier1",
                        "status": "success",
                        "actor_id": actor.actor_id,
                        "platform": actor.platform,
                        "role": actor.role,
                        "action": "newapi_clear_channel_error",
                        "target_id": tokens[1],
                        "result": res,
                    }
                )
                yield event.plain_result(self._json_text(res))
            elif op in {"enable", "disable"}:
                if len(tokens) < 2:
                    yield event.plain_result(f"用法: /站点B {op} <channel_id>")
                    return
                enabled = op == "enable"
                prep = await self._prepare_confirmation(
                    actor,
                    action="newapi_toggle_channel",
                    target_id=tokens[1],
                    params={"enabled": enabled},
                    summary=f"{'启用' if enabled else '禁用'} 站点B (New API) 渠道 {tokens[1]}",
                )
                yield event.plain_result(self._json_text(prep))
            elif op in {"token_enable", "token_disable"}:
                if len(tokens) < 2:
                    yield event.plain_result(f"用法: /站点B {op} <token_id>")
                    return
                enabled = op == "token_enable"
                prep = await self._prepare_confirmation(
                    actor,
                    action="newapi_toggle_token",
                    target_id=tokens[1],
                    params={"enabled": enabled},
                    summary=f"{'启用' if enabled else '禁用'} 站点B (New API) 令牌 {tokens[1]}",
                )
                yield event.plain_result(self._json_text(prep))
            else:
                yield event.plain_result(
                    "不支持的 /newapi 子命令。支持: status, channels, tokens, check, clear, enable, disable, token_enable, token_disable"
                )
        except (ApiOpsClientError, PermissionError, ValueError, RuntimeError) as exc:
            yield event.plain_result(self._redact(str(exc)))

    @filter.command("站点B")
    async def haina_command(
        self,
        event: AstrMessageEvent,
        subcmd: str = "",
        arg1: str = "",
        arg2: str = "",
    ):
        async for msg in self.newapi_command(event, subcmd=subcmd, arg1=arg1, arg2=arg2):
            yield msg

    # --- Deterministic IM feature dispatcher (site A + site B) ---

    async def _dispatch_deterministic_message(
        self,
        event: AstrMessageEvent,
        raw_text: str,
    ) -> str | None:
        raw = _normalize_qqbot_input(_strip_wrapper_for_command(raw_text))
        if not raw:
            return None

        parts = raw.split()
        raw_head = parts[0]
        had_slash = raw_head.startswith("/")
        head = raw_head.lstrip("/").strip()
        head_low = head.lower()

        # Never intercept existing slash commands handled by dedicated @filter.command methods.
        if had_slash and head_low in {
            "api", "sub2", "newapi", "站点A", "站点B", "确认", "取消", "微信监听", "微信白名单"
        }:
            return None

        actor = self._classify(event)
        actor_key = f"{actor.platform}:{actor.group_id or 'dm'}:{actor.actor_id}"
        tail = parts[1:]

        # 1. Exact custom command match (0 LLM tokens)
        custom_cmds = self._get_custom_cmds()
        custom_reply = custom_cmds.match(raw)
        if custom_reply is not None:
            return custom_reply

        # 2. Deterministic help menu & conversation compaction
        if head_low in {"帮助", "菜单", "help"} and not tail:
            custom_names = [c.command for c in custom_cmds.list_commands(enabled_only=True)]
            return render_help_menu(
                is_privileged=actor.is_privileged,
                is_group=actor.role == "group_chat",
                custom_commands=custom_names,
            )

        if head_low in {"compact", "压缩", "压缩上下文"}:
            umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
            force = any(t.lower() in {"force", "强制", "-f"} for t in tail)
            return await compact_conversation(self.context, umo, force=force)

        activity = self._get_activity()

        # 3. 10-minute contextual pagination follow-ups
        user_rates = await activity.get_user_group_rates(actor) if raw in {"下一页", "下页", "上一页", "上页", "再查一次", "刷新", "重新查询"} or raw.startswith(("第", "换成", "查下", "改查")) else None
        followup_reply = await self._site_queries.handle_followup(
            actor_key, raw, user_group_rates=user_rates
        )
        if followup_reply is not None:
            return followup_reply

        # 4. Owner-only management commands
        admin_heads = {"知识库", "自定义命令", "活动配置", "绑定管理", "奖励报表", "机器人总览", "群策略", "巡检", "诊断", "日报", "运维日报", "每日日报", "充值核对"}
        if head in admin_heads:
            try:
                self._require_admin_private(event)
            except PermissionError as exc:
                return str(exc)
            if head == "充值核对":
                if len(tail) != 1 or not re.fullmatch(r"[0-9a-f]{32}", tail[0]):
                    return "用法：/充值核对 <充值单号>（仅查询，不会重复收款或加额）"
                order = self._get_recharge().store.conn.execute(
                    "SELECT * FROM recharge_orders WHERE order_id=?", (tail[0],),
                ).fetchone()
                return self._json_text(dict(order)) if order else "未找到该充值订单。"
            if head == "知识库":
                return activity.admin_knowledge(tail)
            if head == "自定义命令":
                return activity.admin_custom_commands(tail)
            if head == "活动配置":
                return activity.admin_activity_config(tail)
            if head == "绑定管理":
                return await activity.admin_bindings(tail)
            if head == "奖励报表":
                return activity.admin_reward_report(tail)
            if head == "机器人总览":
                return await activity.admin_overview(self._sub2, self._newapi)
            if head == "群策略":
                return activity.admin_group_policy(tail)
            if head in {"巡检", "诊断"}:
                return await activity.admin_diagnostics(self._sub2, self._newapi)
            if head in {"日报", "运维日报", "每日日报"}:
                return await activity.admin_daily_digest(self._sub2, self._newapi)

        # 5. Deterministic public/member commands
        activity_heads = {
            "我的奖励", "我的优惠券", "优惠券", "我的邀请", "邀请奖励", "签到",
            "抽奖", "抽奖次数", "抽奖活动", "成长任务", "领取榜单奖励",
            "转账", "确认转账", "取消转账",
        }
        if (
            head in activity_heads
            and self._secrets is not None
            and not self._secrets.activity_enabled
        ):
            return "活动功能未启用。"
        cooldown_exempt = {"绑定", "解绑", "确认转账", "取消转账", "抽奖活动", "公告"}
        if head in {
            "价格", "模型", "可用模型", "渠道状态", "热门模型", "模型排行",
            "今日排行榜", "排行榜", "公告", "绑定", "解绑",
            "我的余额", "余额", "我的订阅", "今日用量", "我的奖励", "我的优惠券", "优惠券",
            "我的邀请", "邀请奖励", "签到", "抽奖", "抽奖次数", "抽奖活动",
            "成长任务", "领取榜单奖励", "转账", "确认转账", "取消转账",
        }:
            if head not in cooldown_exempt and not actor.is_privileged:
                wait_sec = self._community_store.check_cooldown(actor_key)
                if wait_sec > 0:
                    return f"⏳ 操作太频繁，请 {wait_sec:g} 秒后再试。"

            if head == "价格":
                site_filter = "all"
                page = 1
                tokens = list(tail)
                if tokens and resolve_site_alias(tokens[0]) is not None:
                    site_filter = resolve_site_alias(tokens.pop(0)) or "all"
                if tokens and re.fullmatch(r"\d+", tokens[-1]):
                    page = max(1, int(tokens.pop(-1)))
                model_q = " ".join(tokens).strip()
                rates = await activity.get_user_group_rates(actor)
                return await self._site_queries.query_model_price(
                    actor_key,
                    model_q,
                    page=page,
                    site_filter=site_filter,
                    user_group_rates=rates,
                )
            if head in {"模型", "可用模型"}:
                site_filter = "all"
                page = 1
                tokens = list(tail)
                if tokens and resolve_site_alias(tokens[0]) is not None:
                    site_filter = resolve_site_alias(tokens.pop(0)) or "all"
                if tokens and re.fullmatch(r"\d+", tokens[-1]):
                    page = max(1, int(tokens.pop(-1)))
                model_q = " ".join(tokens).strip()
                return await self._site_queries.query_available_models(
                    actor_key, model_q, page=page, site_filter=site_filter
                )
            if head == "渠道状态":
                site_filter = "all"
                page = 1
                for tok in tail:
                    alias = resolve_site_alias(tok)
                    if alias is not None:
                        site_filter = alias
                    elif re.fullmatch(r"\d+", tok):
                        page = max(1, int(tok))
                return await self._site_queries.query_channel_status(
                    actor_key, page=page, site_filter=site_filter
                )
            if head in {"热门模型", "模型排行"}:
                site_filter = "all"
                for tok in tail:
                    alias = resolve_site_alias(tok)
                    if alias is not None:
                        site_filter = alias
                return await self._site_queries.query_hot_models(site_filter=site_filter)
            if head == "今日排行榜" or head == "排行榜":
                site_filter = "all"
                for tok in tail:
                    alias = resolve_site_alias(tok)
                    if alias is not None:
                        site_filter = alias
                return await self._site_queries.query_today_ranking(site_filter=site_filter)
            if head == "公告":
                site_filter = "all"
                for tok in tail:
                    alias = resolve_site_alias(tok)
                    if alias is not None:
                        site_filter = alias
                return await self._site_queries.query_announcements(site_filter=site_filter)
            if head == "绑定":
                return await activity.handle_bind(actor, tail)
            if head == "解绑":
                return await activity.handle_unbind(actor, tail)
            if head in {"我的余额", "余额"}:
                return await activity.handle_balance(actor, tail)
            if head == "我的订阅":
                return await activity.handle_my_subscriptions(actor)
            if head == "今日用量":
                return await activity.handle_today_usage(actor, tail)
            if head == "我的奖励":
                return await activity.handle_my_rewards(actor, tail)
            if head in {"我的优惠券", "优惠券"}:
                return await activity.handle_my_coupons(actor, tail)
            if head == "我的邀请":
                return await activity.handle_my_invites(actor)
            if head == "邀请奖励":
                return await activity.handle_invite_rules()
            if head == "签到":
                return await activity.handle_checkin(actor, tail)
            if head == "抽奖":
                return await activity.handle_lottery(actor, tail)
            if head == "抽奖次数":
                return await activity.handle_lottery_count(actor, tail)
            if head == "抽奖活动":
                return await activity.handle_lottery_info()
            if head == "成长任务":
                return await activity.handle_growth_tasks(actor, tail)
            if head == "领取榜单奖励":
                return await activity.handle_claim_ranking_reward(actor, tail)
            if head == "转账":
                return await activity.handle_transfer_request(actor, tail)
            if head == "确认转账":
                return await activity.handle_transfer_confirm(actor, tail)
            if head == "取消转账":
                return await activity.handle_transfer_cancel(actor, tail)

        return None

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_qqbot_message(self, event: AstrMessageEvent):
        raw = str(getattr(event, "message_str", "") or "").strip()
        try:
            actor = self._classify(event)
            reply = None
            if actor.role != "group_chat" or self._secrets is None or self._secrets.group_reply_enabled:
                reply = await self._get_recharge().handle(
                    event, actor, _strip_wrapper_for_command(raw),
                )
            if reply is None:
                if not raw:
                    return
                reply = await self._dispatch_deterministic_message(event, raw)
        except Exception as exc:
            reply = self._redact(f"⚠️ 处理指令时遇到异常：{exc}")
        if reply is None:
            return
        stop_fn = getattr(event, "stop_event", None)
        if callable(stop_fn):
            stop_fn()
        yield event.plain_result(self._redact(reply))

    # --- Public LLM Tool ---

    @filter.llm_tool(name="api_ops_public_status")
    async def api_ops_public_status(self, event: AstrMessageEvent) -> str:
        """查询对外公开的服务在线状态与可用模型列表（不包含任何账号、渠道、余额或密钥信息）。"""
        data = await self._public_cache.get_status()
        return json.dumps(data, ensure_ascii=False)

    # --- Tier 1 Admin LLM Tools (Read-Only / Single-Target Health & Clear) ---

    @filter.llm_tool(name="api_ops_system_status")
    async def api_ops_system_status(self, event: AstrMessageEvent) -> str:
        """查询 Sub2API 与 New API 的系统健康状态（仅限主人私聊或 WebUI 管理员）。"""
        self._require_admin_private(event)
        return self._json_text(await self._system_status_data())

    @filter.llm_tool(name="api_ops_sub2_list_accounts")
    async def api_ops_sub2_list_accounts(
        self,
        event: AstrMessageEvent,
        page: int = 1,
        page_size: int = 50,
    ) -> str:
        """查询 Sub2API 账号列表与状态（仅限主人私聊或 WebUI 管理员）。

        Args:
            page(number): 页码，默认 1。
            page_size(number): 每页条数，默认 50。
        """
        self._require_admin_private(event)
        sub2, _ = self._require_clients()
        return self._json_text(compact_sub2_accounts_payload(await sub2.list_accounts(page=page, page_size=page_size)))

    @filter.llm_tool(name="api_ops_sub2_list_models")
    async def api_ops_sub2_list_models(self, event: AstrMessageEvent) -> str:
        """查询 Sub2API 当前模型列表（仅限主人私聊或 WebUI 管理员）。"""
        self._require_admin_private(event)
        sub2, _ = self._require_clients()
        return self._json_text({"models": await sub2.list_models()})

    @filter.llm_tool(name="api_ops_newapi_list_channels")
    async def api_ops_newapi_list_channels(
        self,
        event: AstrMessageEvent,
        page: int = 0,
        page_size: int = 50,
    ) -> str:
        """查询 New API 渠道列表与状态（仅限主人私聊或 WebUI 管理员）。

        Args:
            page(number): 页码，默认 0。
            page_size(number): 每页条数，默认 50。
        """
        self._require_admin_private(event)
        _, newapi = self._require_clients()
        return self._json_text(compact_newapi_channels_payload(await newapi.list_channels(page=page, page_size=page_size)))

    @filter.llm_tool(name="api_ops_newapi_check_channel")
    async def api_ops_newapi_check_channel(
        self,
        event: AstrMessageEvent,
        channel_id: str,
    ) -> str:
        """对单个 New API 渠道执行健康检测（仅限主人私聊或 WebUI 管理员）。

        Args:
            channel_id(string): 渠道 ID。
        """
        self._require_admin_private(event)
        _, newapi = self._require_clients()
        return self._json_text(await newapi.test_channel(channel_id))

    @filter.llm_tool(name="api_ops_newapi_clear_channel_error")
    async def api_ops_newapi_clear_channel_error(
        self,
        event: AstrMessageEvent,
        channel_id: str,
    ) -> str:
        """清除单个 New API 渠道的错误状态（Tier 1 单目标操作，仅限主人私聊或 WebUI 管理员）。

        Args:
            channel_id(string): 渠道 ID。
        """
        actor = self._require_admin_private(event)
        _, newapi = self._require_clients()
        result = await newapi.clear_channel_error(channel_id)
        await self._audit.log(
            {
                "tier": "tier1",
                "status": "success",
                "actor_id": actor.actor_id,
                "platform": actor.platform,
                "role": actor.role,
                "action": "newapi_clear_channel_error",
                "target_id": str(channel_id),
                "result": result,
            }
        )
        return self._json_text(result)

    @filter.llm_tool(name="api_ops_newapi_list_tokens")
    async def api_ops_newapi_list_tokens(
        self,
        event: AstrMessageEvent,
        page: int = 0,
        page_size: int = 50,
    ) -> str:
        """查询 New API 令牌列表（已脱敏，仅限主人私聊或 WebUI 管理员）。

        Args:
            page(number): 页码，默认 0。
            page_size(number): 每页条数，默认 50。
        """
        self._require_admin_private(event)
        _, newapi = self._require_clients()
        return self._json_text(await newapi.list_tokens(page=page, page_size=page_size))

    # --- Tier 2 Admin LLM Tools (Prepare Confirmation ONLY — Never Execute Writes Directly) ---

    @filter.llm_tool(name="api_ops_sub2_toggle_account")
    async def api_ops_sub2_toggle_account(
        self,
        event: AstrMessageEvent,
        account_id: str,
        enabled: bool,
    ) -> str:
        """准备启用或禁用单个 Sub2API 账号（仅生成 6 位二次确认码，不会直接修改）。

        Args:
            account_id(string): Sub2API 账号 ID。
            enabled(boolean): true 为启用，false 为禁用。
        """
        actor = self._require_admin_private(event)
        clean_id = _validate_target_id(account_id, label="account_id")
        clean_enabled = _validate_bool_param(enabled, label="enabled")
        prep = await self._prepare_confirmation(
            actor,
            action="sub2_toggle_account",
            target_id=clean_id,
            params={"enabled": clean_enabled},
            summary=f"{'启用' if clean_enabled else '禁用'} Sub2API 账号 {clean_id}",
        )
        return self._json_text(prep)

    @filter.llm_tool(name="api_ops_sub2_update_account")
    async def api_ops_sub2_update_account(
        self,
        event: AstrMessageEvent,
        account_id: str,
        concurrency: int | None = None,
        weight: int | None = None,
    ) -> str:
        """准备调整单个 Sub2API 账号的并发或权重（仅生成 6 位二次确认码，不会直接修改）。

        Args:
            account_id(string): Sub2API 账号 ID。
            concurrency(number): 可选并发上限。
            weight(number): 可选权重。
        """
        actor = self._require_admin_private(event)
        clean_id = _validate_target_id(account_id, label="account_id")
        if concurrency is None and weight is None:
            raise ValueError("至少需要提供 concurrency 或 weight")
        clean_concurrency = (
            _validate_int_param(concurrency, label="concurrency")
            if concurrency is not None
            else None
        )
        clean_weight = (
            _validate_int_param(weight, label="weight")
            if weight is not None
            else None
        )
        prep = await self._prepare_confirmation(
            actor,
            action="sub2_update_account",
            target_id=clean_id,
            params={"concurrency": clean_concurrency, "weight": clean_weight},
            summary=f"更新 Sub2API 账号 {clean_id} (concurrency={clean_concurrency}, weight={clean_weight})",
        )
        return self._json_text(prep)

    @filter.llm_tool(name="api_ops_sub2_redeem_code")
    async def api_ops_sub2_redeem_code(
        self,
        event: AstrMessageEvent,
        code: str,
        account_id: str = "",
    ) -> str:
        """准备执行 Sub2API 兑换码充值（仅生成 6 位二次确认码与幂等键，不会直接执行）。

        Args:
            code(string): 兑换码。
            account_id(string): 可选目标账号 ID。
        """
        actor = self._require_admin_private(event)
        if isinstance(code, bool):
            raise ValueError("兑换码格式无效")
        clean_code = str(code or "").strip()
        if not clean_code:
            raise ValueError("兑换码不能为空")
        if isinstance(account_id, bool):
            raise ValueError("account_id 格式无效")
        raw_account = str(account_id or "").strip()
        clean_account = (
            _validate_target_id(raw_account, label="account_id") if raw_account else ""
        )
        prep = await self._prepare_confirmation(
            actor,
            action="sub2_redeem_code",
            target_id=clean_account or "default",
            params={"code": clean_code, "account_id": clean_account or None},
            summary=f"兑换 Sub2API 兑换码（账号: {clean_account or 'default'}）",
        )
        return self._json_text(prep)

    @filter.llm_tool(name="api_ops_newapi_toggle_channel")
    async def api_ops_newapi_toggle_channel(
        self,
        event: AstrMessageEvent,
        channel_id: str,
        enabled: bool,
    ) -> str:
        """准备启用或禁用单个 New API 渠道（仅生成 6 位二次确认码，不会直接修改）。

        Args:
            channel_id(string): New API 渠道 ID。
            enabled(boolean): true 为启用，false 为禁用。
        """
        actor = self._require_admin_private(event)
        clean_id = _validate_target_id(channel_id, label="channel_id")
        clean_enabled = _validate_bool_param(enabled, label="enabled")
        prep = await self._prepare_confirmation(
            actor,
            action="newapi_toggle_channel",
            target_id=clean_id,
            params={"enabled": clean_enabled},
            summary=f"{'启用' if clean_enabled else '禁用'} New API 渠道 {clean_id}",
        )
        return self._json_text(prep)

    @filter.llm_tool(name="api_ops_newapi_update_channel")
    async def api_ops_newapi_update_channel(
        self,
        event: AstrMessageEvent,
        channel_id: str,
        weight: int | None = None,
        priority: int | None = None,
        quota: int | None = None,
    ) -> str:
        """准备调整单个 New API 渠道的权重、优先级或额度（仅生成 6 位二次确认码，不会直接修改）。

        Args:
            channel_id(string): New API 渠道 ID。
            weight(number): 可选权重。
            priority(number): 可选优先级。
            quota(number): 可选额度。
        """
        actor = self._require_admin_private(event)
        clean_id = _validate_target_id(channel_id, label="channel_id")
        if weight is None and priority is None and quota is None:
            raise ValueError("至少需要提供 weight、priority 或 quota")
        clean_weight = (
            _validate_int_param(weight, label="weight")
            if weight is not None
            else None
        )
        clean_priority = (
            _validate_int_param(priority, label="priority", allow_negative=True)
            if priority is not None
            else None
        )
        clean_quota = (
            _validate_int_param(quota, label="quota")
            if quota is not None
            else None
        )
        prep = await self._prepare_confirmation(
            actor,
            action="newapi_update_channel",
            target_id=clean_id,
            params={
                "weight": clean_weight,
                "priority": clean_priority,
                "quota": clean_quota,
            },
            summary=f"更新 New API 渠道 {clean_id}",
        )
        return self._json_text(prep)

    @filter.llm_tool(name="api_ops_newapi_create_token")
    async def api_ops_newapi_create_token(
        self,
        event: AstrMessageEvent,
        name: str,
        remain_quota: int = 0,
        unlimited_quota: bool = False,
        models: str = "",
    ) -> str:
        """准备创建 New API 令牌（仅生成 6 位二次确认码，不会直接创建）。

        Args:
            name(string): 令牌名称。
            remain_quota(number): 剩余额度。
            unlimited_quota(boolean): 是否无限额度。
            models(string): 可选允许模型列表（逗号分隔）。
        """
        actor = self._require_admin_private(event)
        if isinstance(name, bool):
            raise ValueError("令牌名称不能为空")
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("令牌名称不能为空")
        clean_quota = _validate_int_param(remain_quota, label="remain_quota")
        clean_unlimited = _validate_bool_param(
            unlimited_quota, label="unlimited_quota"
        )
        if isinstance(models, bool):
            raise ValueError("models 格式无效")
        prep = await self._prepare_confirmation(
            actor,
            action="newapi_create_token",
            target_id=clean_name,
            params={
                "name": clean_name,
                "remain_quota": clean_quota,
                "unlimited_quota": clean_unlimited,
                "models": str(models or "").strip(),
            },
            summary=f"创建 New API 令牌 {clean_name}",
        )
        return self._json_text(prep)

    @filter.llm_tool(name="api_ops_newapi_toggle_token")
    async def api_ops_newapi_toggle_token(
        self,
        event: AstrMessageEvent,
        token_id: str,
        enabled: bool,
    ) -> str:
        """准备启用或禁用单个 New API 令牌（仅生成 6 位二次确认码，不会直接修改）。

        Args:
            token_id(string): 令牌 ID。
            enabled(boolean): true 为启用，false 为禁用。
        """
        actor = self._require_admin_private(event)
        clean_id = _validate_target_id(token_id, label="token_id")
        clean_enabled = _validate_bool_param(enabled, label="enabled")
        prep = await self._prepare_confirmation(
            actor,
            action="newapi_toggle_token",
            target_id=clean_id,
            params={"enabled": clean_enabled},
            summary=f"{'启用' if clean_enabled else '禁用'} New API 令牌 {clean_id}",
        )
        return self._json_text(prep)
