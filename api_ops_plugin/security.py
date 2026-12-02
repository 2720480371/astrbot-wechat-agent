from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from decimal import Decimal, InvalidOperation
from pathlib import Path
import re
import secrets
import time
from typing import Any, Callable, Iterable
from urllib.parse import urlparse
import uuid


REDACTED = "[REDACTED]"

DESKTOP_TOOLS: frozenset[str] = frozenset(
    {
        "wechat_agent",
        "wechat_observe",
        "wechat_screenshot",
        "wechat_action",
        "wechat_listener_control",
    }
)

PUBLIC_API_TOOLS: frozenset[str] = frozenset({"api_ops_public_status"})

ADMIN_API_TOOLS: frozenset[str] = frozenset(
    {
        "api_ops_system_status",
        "api_ops_sub2_list_accounts",
        "api_ops_sub2_list_models",
        "api_ops_newapi_list_channels",
        "api_ops_newapi_check_channel",
        "api_ops_newapi_clear_channel_error",
        "api_ops_newapi_list_tokens",
        "api_ops_sub2_toggle_account",
        "api_ops_sub2_update_account",
        "api_ops_sub2_redeem_code",
        "api_ops_newapi_toggle_channel",
        "api_ops_newapi_update_channel",
        "api_ops_newapi_create_token",
        "api_ops_newapi_toggle_token",
    }
)

FORBIDDEN_TIER3_ACTIONS: frozenset[str] = frozenset(
    {
        "accounts_export",
        "export_accounts",
        "batch_delete",
        "batch_clear",
        "raw_api",
    }
)

DEFAULT_PRIVATE_PLATFORMS: frozenset[str] = frozenset({"wechat_desktop"})

_SENSITIVE_FIELD_NAMES: frozenset[str] = frozenset(
    {
        "x-api-key",
        "x_api_key",
        "new-api-user",
        "new_api_user",
        "authorization",
        "api_key",
        "apikey",
        "api-key",
        "read_key",
        "write_key",
        "scoped_admin_key",
        "primary_key",
        "admin_token",
        "access_token",
        "token_key",
        "secret_key",
        "key",
        "token",
        "secret",
        "password",
        "passwd",
    }
)

# Non-backtracking linear O(n) patterns (bounded whitespace quantifiers, disjoint classes,
# complete state partitioning for quoted values with closing-quote or EOL/EOF termination).
_DQ_BODY = r'(?:[^"\\\r\n]+|\\[^\r\n]|\\(?=\r|\n|$))+'
_SQ_BODY = r"(?:[^'\\\r\n]+|\\[^\r\n]|\\(?=\r|\n|$))+"
_BEARER_RE = re.compile(
    r'(?i)(Bearer[ \t]{1,8})'
    rf'(?:"({_DQ_BODY})("|(?=\r|\n|$))'
    rf"|'({_SQ_BODY})('|(?=\r|\n|$))"
    r'|([A-Za-z0-9._~+/=-]{4,}))'
)
_SK_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
_QUOTED_SECRET_RE = re.compile(
    r'(?i)(["\'](?:x-api-key|new-api-user|authorization|api[_-]?key|apikey|'
    r'read[_-]?key|write[_-]?key|scoped[_-]?admin[_-]?key|primary[_-]?key|'
    r'admin[_-]?token|access[_-]?token|token[_-]?key|secret[_-]?key|'
    r'secret|password|passwd|token|key)["\'][ \t]{0,8}:[ \t]{0,8})'
    rf'(?:"({_DQ_BODY})("|(?=\r|\n|$))'
    rf"|'({_SQ_BODY})('|(?=\r|\n|$)))"
)
_AUTH_HEADER_RE = re.compile(
    r'(?i)\b(authorization)([ \t]{0,8}[:=][ \t]{0,8})'
    r'(?:(Bearer|Basic|Token)([ \t]{1,8})|(?!(?:Bearer|Basic|Token)[ \t]))'
    rf'(?:"({_DQ_BODY})("|(?=\r|\n|$))'
    rf"|'({_SQ_BODY})('|(?=\r|\n|$))"
    r'|([^\s"\',;\r\n\]\}]+))'
)
_KV_SECRET_RE = re.compile(
    r'(?i)(?<![A-Za-z0-9_-])(x-api-key|new-api-user|api[_-]?key|apikey|'
    r'read[_-]?key|write[_-]?key|scoped[_-]?admin[_-]?key|primary[_-]?key|'
    r'admin[_-]?token|access[_-]?token|token[_-]?key|secret[_-]?key|'
    r'password|passwd|token|secret|key)([ \t]{0,8}[:=][ \t]{0,8})'
    rf'(?:"({_DQ_BODY})("|(?=\r|\n|$))'
    rf"|'({_SQ_BODY})('|(?=\r|\n|$))"
    r'|([^\s"\',;\r\n\]\}]+))'
)


class SecretConfigError(RuntimeError):
    """Raised when api_ops secret configuration is missing or invalid."""


class ConfirmationError(ValueError):
    """Raised when a two-step confirmation code is invalid, expired, or mismatched."""


@dataclass(frozen=True)
class ActorContext:
    role: str
    actor_id: str
    platform: str
    group_id: str
    is_admin: bool
    session: str = ""

    @property
    def is_privileged(self) -> bool:
        return self.role in {"owner_private", "webui_admin"}


@dataclass(frozen=True)
class Sub2ApiCredentials:
    base_url: str
    read_key: str
    write_key: str = ""
    public_models: tuple[str, ...] = ()

    def __repr__(self) -> str:
        return (
            f"Sub2ApiCredentials(base_url={self.base_url!r}, "
            f"read_key={REDACTED!r}, "
            f"write_key={REDACTED if self.write_key else ''!r}, "
            f"public_models={self.public_models!r})"
        )


@dataclass(frozen=True)
class NewApiCredentials:
    base_url: str
    admin_token: str
    user_id: str
    public_models: tuple[str, ...] = ()

    def __repr__(self) -> str:
        return (
            f"NewApiCredentials(base_url={self.base_url!r}, "
            f"admin_token={REDACTED!r}, "
            f"user_id={REDACTED!r}, "
            f"public_models={self.public_models!r})"
        )


@dataclass(frozen=True)
class ApiOpsSecrets:
    sub2api: Sub2ApiCredentials
    newapi: NewApiCredentials
    owner_wxids: frozenset[str] = field(default_factory=frozenset)
    group_reply_enabled: bool = True
    recharge_enabled: bool = False
    activity_enabled: bool = True
    recharge_rates: dict[str, Decimal] = field(default_factory=dict)

    def secret_literals(self) -> tuple[str, ...]:
        candidates = [
            self.sub2api.read_key,
            self.sub2api.write_key,
            self.newapi.admin_token,
        ]
        unique = {item for item in candidates if item and len(item) >= 6}
        return tuple(sorted(unique, key=len, reverse=True))

    def __repr__(self) -> str:
        return (
            f"ApiOpsSecrets(sub2api={self.sub2api!r}, "
            f"newapi={self.newapi!r}, "
            f"owner_wxids={sorted(self.owner_wxids)!r})"
        )


def is_group_session(session: str | None) -> bool:
    value = str(session or "").strip()
    if not value:
        return False
    lowered = value.lower()
    return ":groupmessage:" in lowered or "@chatroom" in lowered


def _call_or_attr(obj: Any, name: str, default: Any = "") -> Any:
    attr = getattr(obj, name, None)
    if attr is None:
        return default
    if callable(attr):
        return attr()
    return attr


def classify_actor(
    event: Any,
    *,
    owner_wxids: Iterable[str] | None = None,
    private_platforms: Iterable[str] | None = None,
) -> ActorContext:
    platform = str(_call_or_attr(event, "get_platform_name", "") or "").strip()
    actor_id = str(_call_or_attr(event, "get_sender_id", "") or "").strip()
    group_id = str(_call_or_attr(event, "get_group_id", "") or "").strip()
    umo = str(_call_or_attr(event, "unified_msg_origin", "") or "").strip()
    session_id = str(_call_or_attr(event, "get_session_id", "") or "").strip()
    session = umo or session_id
    is_admin = bool(_call_or_attr(event, "is_admin", False))

    owners = {str(x).strip() for x in (owner_wxids or ()) if str(x).strip()}
    priv_platforms = {
        str(x).strip() for x in (private_platforms or DEFAULT_PRIVATE_PLATFORMS) if str(x).strip()
    } or set(DEFAULT_PRIVATE_PLATFORMS)

    # Group isolation takes absolute precedence over admin/owner privileges.
    if (
        bool(group_id)
        or is_group_session(umo)
        or is_group_session(group_id)
        or is_group_session(session_id)
    ):
        role = "group_chat"
    elif platform == "webchat" and is_admin:
        role = "webui_admin"
    elif platform in priv_platforms and (is_admin or (actor_id and actor_id in owners)):
        role = "owner_private"
    else:
        role = "public_user"

    return ActorContext(
        role=role,
        actor_id=actor_id,
        platform=platform,
        group_id=group_id,
        is_admin=is_admin,
        session=session,
    )


def require_privileged_private(
    event: Any,
    *,
    owner_wxids: Iterable[str] | None = None,
    private_platforms: Iterable[str] | None = None,
) -> ActorContext:
    actor = classify_actor(
        event,
        owner_wxids=owner_wxids,
        private_platforms=private_platforms,
    )
    if actor.role == "group_chat":
        raise PermissionError("群聊中禁止执行 API 运维写操作或敏感查询，请切换到主人私聊或 WebUI 管理面板。")
    if not actor.is_privileged:
        raise PermissionError("仅限主人私聊或 WebUI 管理员执行此 API 运维操作。")
    return actor


def strip_privileged_tools(func_tool: Any, actor: ActorContext) -> list[str]:
    if func_tool is None or actor.is_privileged:
        return []

    existing: list[str] = []
    names_attr = getattr(func_tool, "names", None)
    if callable(names_attr):
        existing = [str(x) for x in names_attr()]
    elif isinstance(names_attr, Iterable) and not isinstance(names_attr, (str, bytes)):
        existing = [str(x) for x in names_attr]
    elif hasattr(func_tool, "tools"):
        tools_attr = getattr(func_tool, "tools", None)
        if isinstance(tools_attr, dict):
            existing = [
                str(getattr(val, "name", None) or key)
                for key, val in tools_attr.items()
            ]
        elif isinstance(tools_attr, Iterable) and not isinstance(tools_attr, (str, bytes)):
            existing = [
                str(t if isinstance(t, str) else getattr(t, "name", ""))
                for t in tools_attr
            ]

    dynamic_admin = {
        name for name in existing if name.startswith("api_ops_") and name not in PUBLIC_API_TOOLS
    }
    targets = set(DESKTOP_TOOLS) | set(ADMIN_API_TOOLS) | dynamic_admin
    removed = [name for name in existing if name in targets]

    remove_fn = getattr(func_tool, "remove_tool", None)
    if callable(remove_fn):
        for name in sorted(targets):
            remove_fn(name)
    return removed


def _replace_quoted_secret(m: re.Match[str]) -> str:
    prefix = m.group(1)
    if m.group(2) is not None:
        return f'{prefix}"{REDACTED}{m.group(3) or ""}'
    return f"{prefix}'{REDACTED}{m.group(5) or ''}"


def _replace_auth_header(m: re.Match[str]) -> str:
    prefix = f"{m.group(1)}{m.group(2)}{m.group(3) or ''}{m.group(4) or ''}"
    if m.group(5) is not None:
        return f'{prefix}"{REDACTED}{m.group(6) or ""}'
    if m.group(7) is not None:
        return f"{prefix}'{REDACTED}{m.group(8) or ''}"
    return f"{prefix}{REDACTED}"


def _replace_bearer(m: re.Match[str]) -> str:
    if m.group(2) is not None:
        return f'{m.group(1)}"{REDACTED}{m.group(3) or ""}'
    if m.group(4) is not None:
        return f"{m.group(1)}'{REDACTED}{m.group(5) or ''}"
    return f"{m.group(1)}{REDACTED}"


def _replace_kv_secret(m: re.Match[str]) -> str:
    prefix = f"{m.group(1)}{m.group(2)}"
    if m.group(3) is not None:
        return f'{prefix}"{REDACTED}{m.group(4) or ""}'
    if m.group(5) is not None:
        return f"{prefix}'{REDACTED}{m.group(6) or ''}"
    return f"{prefix}{REDACTED}"


def redact_secrets(text: str, *, extra_secrets: Iterable[str] = ()) -> str:
    if not isinstance(text, str):
        text = str(text)
    if not text:
        return text

    result = text
    literals = sorted(
        {str(s) for s in extra_secrets if s and len(str(s)) >= 6},
        key=len,
        reverse=True,
    )
    for secret in literals:
        if secret in result:
            result = result.replace(secret, REDACTED)

    result = _QUOTED_SECRET_RE.sub(_replace_quoted_secret, result)
    result = _AUTH_HEADER_RE.sub(_replace_auth_header, result)
    result = _BEARER_RE.sub(_replace_bearer, result)
    result = _SK_KEY_RE.sub(REDACTED, result)
    result = _JWT_RE.sub(REDACTED, result)
    result = _KV_SECRET_RE.sub(_replace_kv_secret, result)
    return result


def redact_obj(value: Any, *, extra_secrets: Iterable[str] = ()) -> Any:
    if isinstance(value, str):
        return redact_secrets(value, extra_secrets=extra_secrets)
    if isinstance(value, dict):
        sanitized: dict[Any, Any] = {}
        for key, item in value.items():
            key_str = str(key)
            if key_str.lower() in _SENSITIVE_FIELD_NAMES:
                sanitized[key] = REDACTED if item not in (None, "") else ""
            else:
                sanitized[key] = redact_obj(item, extra_secrets=extra_secrets)
        return sanitized
    if isinstance(value, list):
        return [redact_obj(item, extra_secrets=extra_secrets) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_obj(item, extra_secrets=extra_secrets) for item in value)
    return value


def _validate_url(url: str, *, label: str, allow_insecure_http_for_tests: bool) -> str:
    cleaned = str(url or "").strip().rstrip("/")
    if not cleaned:
        raise SecretConfigError(f"缺少必填字段 {label}")
    parsed = urlparse(cleaned)
    if not parsed.netloc:
        raise SecretConfigError(f"{label} URL 无效")
    if parsed.scheme == "https":
        return cleaned
    if allow_insecure_http_for_tests and parsed.scheme == "http":
        return cleaned
    raise SecretConfigError(f"{label} 必须使用 https:// 协议")


def _normalize_models(raw: Any) -> tuple[str, ...]:
    if not raw:
        return ()
    if not isinstance(raw, list):
        raise SecretConfigError("public_models 必须是字符串列表")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        text = str(item or "").strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return tuple(out)


def _optional_bool(payload: dict[str, Any], key: str, default: bool) -> bool:
    raw = payload.get(key, default)
    if not isinstance(raw, bool):
        raise SecretConfigError(f"{key} 必须是布尔值")
    return raw


def _normalize_recharge_rates(raw: Any) -> dict[str, Decimal]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise SecretConfigError("recharge_rates 必须是对象")
    rates: dict[str, Decimal] = {}
    for site in ("fuhuayun", "haina"):
        value = raw.get(site)
        if value is None or str(value).strip() == "":
            continue
        try:
            rate = Decimal(str(value).strip())
        except InvalidOperation as exc:
            raise SecretConfigError(f"recharge_rates.{site} 必须是正数") from exc
        if not rate.is_finite() or rate <= 0:
            raise SecretConfigError(f"recharge_rates.{site} 必须是正数")
        rates[site] = rate
    return rates


def load_api_ops_secrets(
    path: str | Path | None = None,
    *,
    allow_insecure_http_for_tests: bool = False,
) -> ApiOpsSecrets:
    secret_path = (
        Path(path)
        if path is not None
        else Path(os.getenv("API_OPS_SECRET_FILE", "/run/secrets/api_ops.json"))
    )
    if not secret_path.is_file():
        raise SecretConfigError(f"API 运维密钥文件不存在: {secret_path}")
    try:
        raw_text = secret_path.read_text(encoding="utf-8")
        payload = json.loads(raw_text)
    except (OSError, ValueError, TypeError) as exc:
        raise SecretConfigError("读取或解析 API 运维密钥文件失败") from exc

    if not isinstance(payload, dict):
        raise SecretConfigError("API 运维密钥文件顶层必须是 JSON 对象")

    sub2_raw = payload.get("sub2api")
    newapi_raw = payload.get("newapi")
    if not isinstance(sub2_raw, dict):
        raise SecretConfigError("缺少必填对象 sub2api")
    if not isinstance(newapi_raw, dict):
        raise SecretConfigError("缺少必填对象 newapi")

    sub2_url = _validate_url(
        sub2_raw.get("base_url", ""),
        label="sub2api.base_url",
        allow_insecure_http_for_tests=allow_insecure_http_for_tests,
    )
    read_key = str(
        sub2_raw.get("read_key")
        or sub2_raw.get("scoped_admin_key")
        or ""
    ).strip()
    if not read_key:
        raise SecretConfigError("缺少必填字段 sub2api.read_key")
    write_key = str(
        sub2_raw.get("write_key")
        or sub2_raw.get("primary_key")
        or ""
    ).strip()
    sub2_models = _normalize_models(sub2_raw.get("public_models", []))

    newapi_url = _validate_url(
        newapi_raw.get("base_url", ""),
        label="newapi.base_url",
        allow_insecure_http_for_tests=allow_insecure_http_for_tests,
    )
    admin_token = str(newapi_raw.get("admin_token") or "").strip()
    user_id = str(newapi_raw.get("user_id") or "").strip()
    if not admin_token:
        raise SecretConfigError("缺少必填字段 newapi.admin_token")
    if not user_id:
        raise SecretConfigError("缺少必填字段 newapi.user_id")
    newapi_models = _normalize_models(newapi_raw.get("public_models", []))

    owners_raw = payload.get("owner_wxids", payload.get("owner_ids", []))
    if owners_raw is None:
        owners_raw = []
    if not isinstance(owners_raw, list):
        raise SecretConfigError("owner_wxids 必须是列表")
    owner_wxids = frozenset(str(x).strip() for x in owners_raw if str(x).strip())
    group_reply_enabled = _optional_bool(payload, "group_reply_enabled", True)
    recharge_enabled = _optional_bool(payload, "recharge_enabled", False)
    activity_enabled = _optional_bool(payload, "activity_enabled", True)
    recharge_rates = _normalize_recharge_rates(payload.get("recharge_rates"))
    if recharge_enabled and set(recharge_rates) != {"fuhuayun", "haina"}:
        raise SecretConfigError("启用充值时，recharge_rates 必须配置 fuhuayun 与 haina")

    return ApiOpsSecrets(
        sub2api=Sub2ApiCredentials(
            base_url=sub2_url,
            read_key=read_key,
            write_key=write_key,
            public_models=sub2_models,
        ),
        newapi=NewApiCredentials(
            base_url=newapi_url,
            admin_token=admin_token,
            user_id=user_id,
            public_models=newapi_models,
        ),
        owner_wxids=owner_wxids,
        group_reply_enabled=group_reply_enabled,
        recharge_enabled=recharge_enabled,
        activity_enabled=activity_enabled,
        recharge_rates=recharge_rates,
    )


@dataclass(frozen=True)
class PendingConfirmation:
    code: str
    actor_id: str
    platform: str
    action: str
    target_id: str
    params: dict[str, Any]
    idempotency_key: str
    created_at: float
    expires_at: float
    summary: str = ""


class ConfirmationStore:
    """Async-safe 6-digit single-use confirmation store with strict actor/platform binding."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds 必须大于 0")
        self._ttl_seconds = float(ttl_seconds)
        self._clock = clock
        self._lock = asyncio.Lock()
        self._entries: dict[str, PendingConfirmation] = {}

    def _prune_expired_locked(self, now: float) -> None:
        expired = [code for code, entry in self._entries.items() if now >= entry.expires_at]
        for code in expired:
            self._entries.pop(code, None)

    async def create(
        self,
        *,
        actor_id: str,
        platform: str,
        action: str,
        target_id: str,
        params: dict[str, Any] | None = None,
        summary: str = "",
    ) -> PendingConfirmation:
        actor_clean = str(actor_id or "").strip()
        platform_clean = str(platform or "").strip()
        action_clean = str(action or "").strip()
        target_clean = str(target_id or "").strip()
        if not actor_clean or not platform_clean:
            raise ConfirmationError("创建确认码需要有效的操作者与平台标识")
        if not action_clean or not target_clean:
            raise ConfirmationError("创建确认码需要明确的操作类型与目标 ID")
        if action_clean in FORBIDDEN_TIER3_ACTIONS:
            raise PermissionError(f"永久禁止 Tier 3 操作: {action_clean}")

        params_copy = copy.deepcopy(params) if params is not None else {}

        async with self._lock:
            now = self._clock()
            self._prune_expired_locked(now)
            for _ in range(32):
                candidate = f"{secrets.randbelow(1_000_000):06d}"
                if candidate not in self._entries:
                    code = candidate
                    break
            else:
                raise RuntimeError("无法生成唯一确认码")

            entry = PendingConfirmation(
                code=code,
                actor_id=actor_clean,
                platform=platform_clean,
                action=action_clean,
                target_id=target_clean,
                params=params_copy,
                idempotency_key=uuid.uuid4().hex,
                created_at=now,
                expires_at=now + self._ttl_seconds,
                summary=summary,
            )
            self._entries[code] = entry
            return entry

    async def consume(
        self,
        code: str,
        *,
        actor_id: str,
        platform: str,
    ) -> PendingConfirmation:
        code_clean = str(code or "").strip()
        actor_clean = str(actor_id or "").strip()
        platform_clean = str(platform or "").strip()
        if not re.fullmatch(r"\d{6}", code_clean):
            raise ConfirmationError("确认码格式无效，应为 6 位数字。")

        async with self._lock:
            entry = self._entries.get(code_clean)
            if entry is None:
                raise ConfirmationError("确认码无效、已过期或已使用。")

            now = self._clock()
            if now >= entry.expires_at:
                self._entries.pop(code_clean, None)
                raise ConfirmationError("确认码已过期（超过 60 秒），请重新发起操作。")

            # Strict binding: mismatch MUST reject WITHOUT consuming the pending code.
            if entry.actor_id != actor_clean or entry.platform != platform_clean:
                raise ConfirmationError("确认码与当前操作者或平台不匹配，已拒绝执行。")

            return self._entries.pop(code_clean)

    async def cancel(
        self,
        code: str | None = None,
        *,
        actor_id: str,
        platform: str,
    ) -> list[PendingConfirmation]:
        actor_clean = str(actor_id or "").strip()
        platform_clean = str(platform or "").strip()
        code_clean = str(code or "").strip()

        async with self._lock:
            now = self._clock()
            self._prune_expired_locked(now)
            if code_clean:
                entry = self._entries.get(code_clean)
                if entry is None:
                    raise ConfirmationError("未找到对应的待确认操作。")
                if entry.actor_id != actor_clean or entry.platform != platform_clean:
                    raise ConfirmationError("确认码与当前操作者或平台不匹配，无权取消。")
                return [self._entries.pop(code_clean)]

            matched = [
                k
                for k, entry in self._entries.items()
                if entry.actor_id == actor_clean and entry.platform == platform_clean
            ]
            return [self._entries.pop(k) for k in matched]


class AuditLogger:
    """Append-only redacted JSONL audit trail."""

    def __init__(
        self,
        path: str | Path,
        *,
        extra_secrets: Iterable[str] = (),
    ) -> None:
        self._path = Path(path)
        self._extra_secrets = tuple(str(x) for x in extra_secrets if x)
        self._lock = asyncio.Lock()

    @property
    def path(self) -> Path:
        return self._path

    def update_secrets(self, extra_secrets: Iterable[str]) -> None:
        self._extra_secrets = tuple(str(x) for x in extra_secrets if x)

    def write_sync(self, record: dict[str, Any]) -> dict[str, Any]:
        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            **record,
        }
        redacted = redact_obj(payload, extra_secrets=self._extra_secrets)
        line = json.dumps(redacted, ensure_ascii=False, separators=(",", ":"))
        self._path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        fd = os.open(str(self._path), flags, 0o600)
        try:
            os.write(fd, (line + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        return redacted

    async def log(self, record: dict[str, Any]) -> dict[str, Any]:
        async with self._lock:
            return self.write_sync(record)
